var _selectedModels=[];
var _editingProvider=null; // original provider name when editing (rename source)
var _discoverPlan=null; // {id, status, error} from /api/providers/discover for commandcode

// Keep the sign-in panel honest about the CURRENT type selection: an API
// vendor has no Google sign-in to offer, a subscription has nothing else.
document.addEventListener('change',function(ev){
  if(ev.target && ev.target.id==='provType'){
    if(typeof refreshProviderIdentity==='function')refreshProviderIdentity();
    // A subscription has no credential to Test until its sign-in is finished,
    // and the sign-in needs the provider row saved first — so Save must not wait
    // for a passing Test on sign-in types.
    if(typeof _provIsSubscription==='function' && _provIsSubscription()){
      var sb=document.getElementById('provSaveBtn'); if(sb) sb.disabled=false;
    }
  }
});
function loadPresets(){api('GET','/api/providers/presets').then(function(d){var s=document.getElementById('provPreset');Object.keys(d.presets||{}).forEach(function(k){s.innerHTML+='<option value="'+k+'">'+k+'</option>'})})}

function loadPreset(){var k=document.getElementById('provPreset').value;if(!k)return;showAddProvForm();api('GET','/api/providers/presets').then(function(d){var p=(d.presets||{})[k];if(!p)return;
  // A preset name is only a DEFAULT: a second subscription of the same vendor
  // must not overwrite the first, so pick the first free name (gemini, gemini2,
  // gemini3, ...) from the providers already configured.
  api('GET','/api/providers').then(function(cfg){
    var taken=Object.keys((cfg&&cfg.providers)||{});
    var nm=k, i=1;
    while(taken.indexOf(nm)!==-1){i=i+1;nm=k+i}
    document.getElementById('provName').value=nm;var _urlE=document.getElementById('provUrl');_urlE.disabled=false;_urlE.placeholder='https://api.openai.com/v1';_urlE.value=p.api_base||'';var _ts=document.getElementById('provType');
    // The preset KEY is the vendor name, and for a subscription that is also the
    // TYPE ("gemini (subscription)"). providerTypeOf() only knows CONFIGURED
    // providers, so it answered '' for a provider that does not exist yet and
    // the form silently fell back to an untyped provider — which then took the
    // HTTP path and could never be tested. Prefer the explicit preset type, then
    // the configured type, then the key itself.
    if(_ts){_ts.value=(p.type||((typeof providerTypeOf==='function')?providerTypeOf(k):'')||k);}
    if(typeof refreshProviderIdentity==='function')refreshProviderIdentity();_selectedModels=[];renderSelected();refreshTestModelOptions();document.getElementById('provSaveBtn').disabled=false})})}

function showAddProvForm(){document.getElementById('provForm').style.display='block';document.getElementById('provName').value='';document.getElementById('provUrl').value='';document.getElementById('provKeyVal').value='';var _msC=document.getElementById('provMaxStreams');if(_msC)_msC.value='';var _rtC=document.getElementById('provReadTimeout');if(_rtC)_rtC.value='';var _ts=document.getElementById('provType');if(_ts)_ts.value='';if(typeof _provTypeSummary==='function')_provTypeSummary();var _pss=document.getElementById('provPlanStatus');if(_pss)_pss.value='active';var _psn=document.getElementById('provPlanNote');if(_psn)_psn.value='';var _urlR=document.getElementById('provUrl');if(_urlR){_urlR.disabled=false;_urlR.placeholder='https://api.openai.com/v1';}_selectedModels=[];_allDiscovered=[];_discFilter='';_discoverPage=0;_discoverPlan=null;_focusSearch=false;_editingProvider=null;renderSelected();refreshTestModelOptions();document.getElementById('testResult').style.display='none';document.getElementById('discoveryResult').style.display='none';document.getElementById('provSaveBtn').disabled=true}

function hideAddProvForm(){document.getElementById('provForm').style.display='none'}

function renderSelected(){var c=document.getElementById('selectedModels');if(_selectedModels.length===0){c.innerHTML='<span style="font-size:0.6875rem;color:hsl(var(--muted-foreground))">none selected — use Discover Models</span>';return}var h='';_selectedModels.forEach(function(m,i){h+='<span style="display:inline-flex;align-items:center;gap:0.1875rem;padding:0.125rem 0.5rem;background:hsl(var(--primary));color:hsl(var(--primary-foreground));border-radius:9999px;font-size:0.6875rem;font-weight:600">'+m+'<button onclick="removeModel('+i+')" style="background:none;border:none;color:inherit;cursor:pointer;font-size:0.75rem;padding:0;line-height:1">✕</button></span>'});c.innerHTML=h}

function removeModel(i){_selectedModels.splice(i,1);renderSelected();updatePillStyles()}

function toggleModel(id){var i=_selectedModels.indexOf(id);if(i>=0)_selectedModels.splice(i,1);else _selectedModels.push(id);renderSelected();updatePillStyles()}

function updatePillStyles(){var ps=document.querySelectorAll('#modelPillList > div');ps.forEach(function(s){var id=s.getAttribute('data-id');if(!id)return;var sel=_selectedModels.indexOf(id)>=0;s.style.background=sel?'hsl(var(--primary))':'hsl(var(--secondary)/0.2)';s.style.color=sel?'hsl(var(--primary-foreground))':'hsl(var(--muted-foreground))';s.style.borderColor=sel?'hsl(var(--primary))':'hsl(var(--card-border))'})}

var _allDiscovered = [];
var _discoverPage = 0;
var _PAGE = 20;
var _discFilter = '';
var _focusSearch = false; // set when re-render was caused by typing in the filter

function discoverModels(){
  var base=document.getElementById('provUrl').value.trim();
  var name=document.getElementById('provName').value.trim();
  // A subscription provider has no URL to discover from — the catalogue comes
  // from the agy binary under this provider's sign-in. Blocking here (before the
  // request) made the server-side plugin path unreachable from the UI, which is
  // exactly the "nothing in provider config can be done without api base"
  // complaint. An empty base is therefore allowed to reach the server, which
  // answers with either the catalogue or "not signed in".
  if(!base&&!_provIsSubscription()){alert('Enter API Base URL first');return}
  var el=document.getElementById('discoveryResult');
  el.style.display='block';el.innerHTML='<div style="font-size:0.75rem;color:hsl(var(--amber-fg))">Discovering models...</div>';
  api('POST','/api/providers/discover',{api_base:_provIsSubscription()?'':base,provider:name}).then(function(d){
    if(!d.ok){el.innerHTML='<div style="font-size:0.75rem;color:hsl(var(--red-fg))">Failed: '+(d.error||'HTTP '+d.status)+'</div>';return}
    _allDiscovered = d.models || [];
    _discoverPlan = {id:d.plan_id||null, status:d.plan_status||null, error:d.plan_error||null};
    _discoverPage = 0; _discFilter = ''; _focusSearch = false;
    renderDiscoverResults();
    refreshTestModelOptions();
  })}

// Populate the "Test with model" dropdown from the SELECTED models only.
function refreshTestModelOptions(){
  var sel=document.getElementById('provTestModel');
  if(!sel) return;
  var prev=sel.value;
  var seen={};var opts=[];
  function add(id){if(!id||seen[id])return;seen[id]=1;opts.push(id)}
  _selectedModels.forEach(add);
  var html=opts.length? '':'<option value="">—</option>';
  opts.forEach(function(m){html+='<option value="'+m.replace(/"/g,'&quot;')+'">'+esc(m)+'</option>'});
  sel.innerHTML=html;
  if(prev&&seen[prev])sel.value=prev;
  else if(opts.length)sel.value=opts[0];
}

function renderDiscoverResults(){
  var el = document.getElementById('discoveryResult');
  if (!el) return;
  var filtered = _allDiscovered;
  if (_discFilter) { var q = _discFilter.toLowerCase(); filtered = _allDiscovered.filter(function(m){ return m.id.toLowerCase().includes(q) }); }
  var total = filtered.length;
  var pages = Math.ceil(total / _PAGE);
  if (_discoverPage >= pages) _discoverPage = Math.max(0, pages - 1);
  var start = _discoverPage * _PAGE;
  var pageModels = filtered.slice(start, start + _PAGE);

  var planHtml='';
  if(_discoverPlan && _discoverPlan.id){
    planHtml = '<div style="font-size:0.6875rem;color:hsl(var(--muted-foreground));margin-bottom:0.375rem">Your plan: <b style="color:hsl(var(--foreground))">'+esc(String(_discoverPlan.id))+'</b>'+( _discoverPlan.status?' &middot; '+esc(String(_discoverPlan.status)):'')+'<span style="margin-left:0.5rem;opacity:0.8">some models need a higher plan or the Anthropic /messages endpoint</span></div>';
  } else if(_discoverPlan && _discoverPlan.error){
    planHtml = '<div style="font-size:0.6875rem;color:hsl(var(--amber-fg));margin-bottom:0.375rem">Plan unknown &mdash; '+esc(String(_discoverPlan.error))+'</div>';
  }

  el.innerHTML = '<input type="text" id="modelSearch" placeholder="Filter '+total+' of '+_allDiscovered.length+' models..." oninput="filterDiscovered()" style="width:100%;padding:0.375rem 0.5rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:var(--radius);color:hsl(var(--foreground));font-size:0.75rem;margin-bottom:0.5rem">' + planHtml;

  if (total === 0) { el.innerHTML+='<div class="empty" style="padding:0.75rem;font-size:0.75rem">No models match filter</div>'; return; }

  var inner = '<div style="font-size:0.6875rem;color:hsl(var(--muted-foreground));margin-bottom:0.375rem;display:flex;justify-content:space-between;align-items:center"><span>'+total+' model'+(total!==1?'s':'')+'</span>';
  if (pages > 1) {
    inner += '<span style="display:flex;align-items:center;gap:0.375rem">';
    inner += '<button '+(start===0?'disabled':'')+' onclick="changePage(-1)" style="font-size:0.625rem;padding:0.125rem 0.375rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:3px;color:hsl(var(--foreground));cursor:pointer;line-height:1">Prev</button>';
    inner += '<span style="font-size:0.625rem;color:hsl(var(--muted-foreground));white-space:nowrap">' + (_discoverPage+1) + '/' + pages + '</span>';
    inner += '<button '+(start+_PAGE>=total?'disabled':'')+' onclick="changePage(1)" style="font-size:0.625rem;padding:0.125rem 0.375rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:3px;color:hsl(var(--foreground));cursor:pointer;line-height:1">Next</button>';
    inner += '<span style="font-size:0.625rem;color:hsl(var(--muted-foreground));margin:0 0.125rem">·</span>';
    inner += '<select onchange="changePageSize(this.value)" style="font-size:0.625rem;padding:0.125rem 0.25rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:3px;color:hsl(var(--foreground));line-height:1;margin-bottom:0">' + [10,20,50,100,999].map(function(n){ return '<option value="'+n+'"'+(n===_PAGE?' selected':'')+'>'+ (n===999?'All':n) +'</option>' }).join('') + '</select>';
    inner += '</span>';
  }
  inner += '</div>';

  inner += '<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:3px" id="modelPillList">';
  pageModels.forEach(function(m){
    var sel = _selectedModels.indexOf(m.id) >= 0;
    inner += '<div data-id="'+esc(m.id)+'" onclick="toggleModel(\''+m.id.replace(/'/g,"\\'")+'\')" style="padding:0.3rem 0.5rem;font-size:0.6875rem;cursor:pointer;border:1px solid '+(sel?'hsl(var(--primary))':'hsl(var(--card-border))')+';background:'+(sel?'hsl(var(--primary))':'hsl(var(--secondary)/0.2)')+';color:'+(sel?'hsl(var(--primary-foreground))':'hsl(var(--muted-foreground))')+';transition:all 0.15s;user-select:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;border-radius:3px;margin-bottom:1px">'+esc(m.id)+'</div>';
  });
  inner += '</div>';
  el.innerHTML += inner;
  var fi = document.getElementById('modelSearch');
  if (fi) {
    fi.value = _discFilter;
    // Re-focus the search box when the re-render was caused by typing, so
    // the user can keep typing without clicking back into the field.
    if (_focusSearch) {
      fi.focus();
      try { fi.setSelectionRange(fi.value.length, fi.value.length); } catch (e) {}
    }
  }
  _focusSearch = false;
}

function changePage(delta){ _discoverPage += delta; renderDiscoverResults() }
function changePageSize(n){ _PAGE = parseInt(n); _discoverPage = 0; renderDiscoverResults() }
function filterDiscovered(){ _discFilter = (document.getElementById('modelSearch')||{}).value||''; _discoverPage = 0; _focusSearch = true; renderDiscoverResults() }

function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}

function testProvider(){var r=document.getElementById('testResult');r.style.display='block';r.textContent='Testing...';
  // A subscription has no HTTP endpoint: send an EMPTY base so the server takes
  // its plugin path instead of probing a URL that cannot answer. Whatever the
  // form still shows (a preset's placeholder URL) must not turn a Google
  // sign-in into a bogus "Authentication failed" 401.
  var _subscription=_provIsSubscription();r.style.color='hsl(var(--amber-fg))';var name=document.getElementById('provName').value.trim();var msel=document.getElementById('provTestModel');var model=msel&&msel.value?msel.value:(_selectedModels[0]||'default');api('POST','/api/providers/test',{api_base:_subscription?'':document.getElementById('provUrl').value,provider:name,model:model}).then(function(d){if(d.ok){r.textContent='Connected — model: '+d.model;r.style.color='hsl(var(--green-fg))';document.getElementById('provSaveBtn').disabled=false}else{var msg=d.error||('HTTP '+(d.status||'?')+' failed');var hint='';if(d.code==='MODEL_NOT_IN_PLAN'||d.code==='permission_error'){hint='<div style="margin-top:0.25rem;font-size:0.6875rem;color:hsl(var(--muted-foreground))">This model isn\u2019t covered by your current plan \u2014 pick another model, upgrade, or use extra on-demand usage.</div>'}else if(d.code==='unsupported_model'){hint='<div style="margin-top:0.25rem;font-size:0.6875rem;color:hsl(var(--muted-foreground))">This model uses the Anthropic /provider/v1/messages shape \u2014 it can\u2019t be reached via /chat/completions.</div>'}r.innerHTML=msg+hint;r.style.color='hsl(var(--red-fg))'}})}

function editProvider(name){_editingProvider=name;api('GET','/api/providers').then(function(d){var p=(d.providers||{})[name];if(!p)return;showAddProvFormForEdit();document.getElementById('provName').value=name;document.getElementById('provUrl').value=p.api_base||'';document.getElementById('provKeyVal').value='';var _msEl=document.getElementById('provMaxStreams');if(_msEl)_msEl.value=(p.max_streams==null?'':String(p.max_streams));var _rtEl=document.getElementById('provReadTimeout');if(_rtEl)_rtEl.value=(p.read_timeout_s==null?'':String(p.read_timeout_s));var _psSel=document.getElementById('provPlanStatus');if(_psSel)_psSel.value=(p.plan_status==='cancelled'?'cancelled':'active');var _psNote=document.getElementById('provPlanNote');if(_psNote)_psNote.value=(p.cancelled_note||'');var tsel=document.getElementById('provType');if(tsel)tsel.value=p.type_declared?(p.type||''):'';if(typeof _provTypeSummary==='function')_provTypeSummary();_selectedModels=(p.models||[]).slice();_allDiscovered=[];_discFilter='';_discoverPage=0;_discoverPlan=null;renderSelected();refreshTestModelOptions();document.getElementById('provSaveBtn').disabled=false;if(typeof refreshProviderIdentity==='function')refreshProviderIdentity()})}

// Like showAddProvForm() but keeps the editing state (original name).
function showAddProvFormForEdit(){document.getElementById('provForm').style.display='block';document.getElementById('provKeyVal').value='';document.getElementById('testResult').style.display='none';document.getElementById('discoveryResult').style.display='none'}

function saveProvider(){var name=document.getElementById('provName').value.trim().replace(/\u00a0/g,' ');if(!name){alert('Provider name is required');return}
  var doSave=function(){var payload={api_base:_provIsSubscription()?'':document.getElementById('provUrl').value.trim(),models:_selectedModels};
    // Declared vendor family. An empty value clears the declaration, leaving the
    // server to infer it from the name — also the way back from a wrong type.
    var tsel=document.getElementById('provType');
    if(tsel)payload.type=(tsel.value||'');
    var kv=document.getElementById('provKeyVal').value.trim();if(kv)payload.api_key=kv;
    // Relay limits. Sent as null when blank so the PUT clears a previous value
    // instead of silently keeping it — "blank means default/unlimited" has to be
    // expressible, and an absent field means "unchanged" on the server side.
    var ms=document.getElementById('provMaxStreams');
    if(ms)payload.max_streams=ms.value.trim()===''?null:parseInt(ms.value,10);
    var rt=document.getElementById('provReadTimeout');
    if(rt)payload.read_timeout_s=rt.value.trim()===''?null:parseFloat(rt.value);
    // Subscription state. Always sent so the form can mark a plan cancelled AND
    // clear it again; absent would mean "unchanged" on the server.
    var pss=document.getElementById('provPlanStatus');
    if(pss)payload.plan_status=pss.value;
    var psn=document.getElementById('provPlanNote');
    if(psn)payload.cancelled_note=psn.value.trim();
    if(_editingProvider){
      // Editing an existing provider: update its config in place (PUT).
      api('PUT','/api/providers/'+encodeURIComponent(_editingProvider),payload).then(function(d){
        if(!d.ok){alert('Error: '+(d.error||'unknown'));return}
        var renamed=name!==_editingProvider;
        var after=function(){location.reload()};
        if(renamed){
          // Name changed: move config entry, chain steps and credentials to the
          // new name (rename endpoint), then reload.
          api('POST','/api/providers/'+encodeURIComponent(_editingProvider)+'/rename',{new_name:name}).then(after).catch(after);
        } else { after(); }
      });
    } else {
      // New provider: create.
      payload.name=name;
      api('POST','/api/providers',payload).then(function(d){if(d.ok){location.reload()}else{alert('Error: '+(d.error||'unknown'))}});
    }
  };
  if(_editingProvider && name!==_editingProvider && !confirm('Rename provider "'+_editingProvider+'" to "'+name+'"? Profile chain steps and credentials move with it.'))return;
  doSave();
}

function deleteProvider(name){if(!confirm('Delete provider "'+name+'"? This removes it from all profile chains.'))return;api('DELETE','/api/providers/'+encodeURIComponent(name)).then(function(d){if(d.ok)location.reload();else alert('Error: '+(d.error||'unknown'))})}

// Endpoint table filter: text matches name / type / base URL; the status
// select narrows to a plan state or to endpoints no profile chain names.
function filterProviders(){
  var body=document.getElementById('providersBody');
  if(!body)return;
  var textEl=document.getElementById('provFilterText');
  var stEl=document.getElementById('provFilterStatus');
  var q=(textEl&&textEl.value?textEl.value:'').trim().toLowerCase();
  var st=stEl&&stEl.value?stEl.value:'all';
  var rows=body.querySelectorAll('tr.prov-row');
  var shown=0;
  rows.forEach(function(tr){
    var name=(tr.getAttribute('data-name')||'').toLowerCase();
    var type=(tr.getAttribute('data-type')||'').toLowerCase();
    var url=(tr.getAttribute('data-url')||'').toLowerCase();
    var matchText=!q||name.indexOf(q)!==-1||type.indexOf(q)!==-1||url.indexOf(q)!==-1;
    var cancelled=tr.getAttribute('data-cancelled')==='1';
    var unused=tr.getAttribute('data-unused')==='1';
    var matchStatus=st==='all'
      ||(st==='active'&&!cancelled)
      ||(st==='cancelled'&&cancelled)
      ||(st==='unused'&&unused);
    var show=matchText&&matchStatus;
    tr.style.display=show?'':'none';
    if(show)shown++;
  });
  var cnt=document.getElementById('provFilterCount');
  if(cnt)cnt.textContent=rows.length?(shown+' of '+rows.length+' shown'):'';
}
// The Configuration tab's own start-up: the preset list it offers, and the
// discovery state it owns. Registered here (not at parse time) so the other three
// tabs never fetch a catalogue they cannot show.
$t(loadPresets);
