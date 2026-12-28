'use strict';
const token=document.querySelector('meta[name="repair-token"]').content;
const $=id=>document.getElementById(id);
const jobs=$('jobs'),empty=$('empty'),drop=$('dropzone'),input=$('file-input');
let mode='balanced', maxBytes=1024**3, local=[], history=[], uploading=false;
const fmt=n=>n>=1024**3?(n/1024**3).toFixed(1)+' GB':n>=1024**2?(n/1024**2).toFixed(1)+' MB':(n/1024).toFixed(1)+' KB';
for(let i=1;i<=12;i++)$('workers').add(new Option(i,i));
const wave=document.querySelector('.wave');
for(let i=0;i<132;i++){
 const x=i*5,h=4+Math.abs(Math.cos(i*.23)*Math.sin(i*.41)*47);
 const line=document.createElementNS(wave.namespaceURI,'path');
 line.setAttribute('d',`M${x} ${60-h}v${2*h}`);wave.append(line)
}
const labels={paused:'Paused',queued:'Queued',running:'Repairing',verified:'Decode passed',review:'Review required',failed:'Failed',cancelled:'Cancelled',uploading:'Uploading'};
const encoders={h264_qsv:'Intel Quick Sync',h264_nvenc:'NVIDIA NVENC',libx264:'CPU · x264'};
function routing(){
 const gpu=$('gpu').value;
 $('routing').textContent=gpu==='distributed-accurate'?'Accuracy first. Deep checks all placements up to 220,000 per sample and replays a wider shortlist. Larger searches use a bounded search.':gpu==='distributed'?'CPU workers decode candidates from one video. Intel OpenCL and NVIDIA CUDA split the scoring. CPU may be faster for short searches.':
 !$('playback').checked?'Recovery only. Playback encoders are idle.':
 gpu==='hybrid'?'Hybrid can encode one file on Intel or NVIDIA while the next repair runs.':
 gpu==='auto'?'Sequential playback encoding with NVIDIA or CPU.':'CPU repair and playback encoding.';
}
$('gpu').onchange=()=>{
 if($('gpu').value.startsWith('distributed') && mode!=='deep')document.querySelector('[data-mode="deep"]').click();
 routing();
};
$('playback').onchange=routing;
routing();
function alertMsg(s){$('alerts').textContent=s; if(s)setTimeout(()=>{if($('alerts').textContent===s)$('alerts').textContent=''},10000);}
document.querySelectorAll('[data-mode]').forEach(b=>b.addEventListener('click',()=>{
 $('saved').textContent='';
 mode=b.dataset.mode;
 if(mode!=='deep' && $('gpu').value.startsWith('distributed'))$('gpu').value='hybrid';
 routing();
 document.querySelectorAll('[data-mode]').forEach(x=>{x.classList.toggle('selected',x===b);x.setAttribute('aria-pressed',String(x===b))});
 $('mode-help').textContent=mode==='deep'?'Wider search with CUDA spatial scoring when enabled. May take longer.':'Fast first pass using CPU workers. Choose Deep for CUDA scoring.';
}));
let nativePicker=false, picking=false, clearing=false, clearIDs=[],pollVersion=0;
const clearButton=$('clear-queue'),clearDialog=$('clear-dialog');
clearButton.onclick=()=>{
 clearIDs=history.map(j=>j.id);
 const count=clearIDs.length+local.length;
 clearDialog.returnValue='cancel';
 $('clear-summary').textContent='Remove '+count+' '+(count===1?'job':'jobs')+' from this queue and stop any running repairs?';
 clearDialog.showModal();
};
clearDialog.onclose=async()=>{
 if(clearDialog.returnValue!=='delete'||clearing||uploading||picking)return;
 clearing=true;pollVersion++;clearButton.disabled=true;clearButton.textContent='Clearing…';
 try{
  const r=await fetch('/api/jobs/clear',{method:'POST',headers:{'X-Repair-Token':token,'Content-Type':'application/json'},body:JSON.stringify(clearIDs)});
  const result=await r.json();
  if(!r.ok)throw Error(result.error);
  const total=result.removed+local.length;
  local=[];
  history=history.filter(j=>!clearIDs.includes(j.id)||result.failed.includes(j.name));
  alertMsg(result.failed.length?'Could not remove '+result.failed.length+' jobs. Close any open files and try again.':'Removed '+total+' '+(total===1?'job':'jobs')+' and cleared working files.');
 }catch(e){alertMsg(e.message)}
 finally{clearing=false;clearButton.textContent='Clear queue & cache';await poll();render()}
};
async function localCommand(action){
 const r=await fetch('/api/'+action,{method:'POST',headers:{
   'X-Repair-Token':token,'X-GPU':$('gpu').value,'X-Workers':$('workers').value,
   'X-Score-Batch':$('score-batch').value,'X-Replay-Concurrency':$('replay-concurrency').value,
   'X-Fallback':$('fallback').checked?'yes':'no','X-Playback':$('playback').checked?'yes':'no','X-Mode':mode,'X-Min-Recovery':$('min-recovery').value||'95'}});
 const result=await r.json();
 if(!r.ok)throw Error(result.error);
 if(result.errors?.length)alertMsg(result.errors.join(' · '));
}
async function chooseFiles(){
 if(!nativePicker){input.click();return}
 if(picking||clearing)return;
 picking=true;clearButton.disabled=true;$('browse').disabled=true;
 try{await localCommand('pick');await poll()}
 catch(e){alertMsg(e.message)}
 finally{picking=false;$('browse').disabled=false;render()}
}
$('exports').onclick=()=>localCommand('exports').catch(e=>alertMsg(e.message));
$('browse').onclick=e=>{e.stopPropagation();chooseFiles()};
drop.onclick=e=>{if(e.target!==input)chooseFiles()};
drop.onkeydown=e=>{if(e.target===drop && (e.key==='Enter'||e.key===' ')){e.preventDefault();chooseFiles()}};
for(const event of ['dragenter','dragover'])drop.addEventListener(event,e=>{e.preventDefault();drop.classList.add('dragging')});
drop.addEventListener('dragleave',e=>{if(!drop.contains(e.relatedTarget))drop.classList.remove('dragging')});
drop.addEventListener('drop',e=>{e.preventDefault();drop.classList.remove('dragging');addFiles([...e.dataTransfer.files])});
document.addEventListener('dragover',e=>e.preventDefault());document.addEventListener('drop',e=>e.preventDefault());
input.addEventListener('change',()=>{addFiles([...input.files]);input.value=''});
function addFiles(files){
 if(clearing||clearDialog.open)return;
 for(const f of files){if(!/\.(mp4|mov|m4v)$/i.test(f.name)){alertMsg('Unsupported file: '+f.name);continue}
 if(f.size>maxBytes||!f.size){alertMsg('File is empty or too large: '+f.name);continue}
 local.push({id:'local-'+crypto.randomUUID(),name:f.name,bytes:f.size,file:f,status:'uploading',progress:0,stage:'Upload pending',message:'Waiting to upload locally',mode,fallback:$("fallback").checked,gpu:$('gpu').value,workers:$('workers').value,score_batch:$('score-batch').value,replay_concurrency:$('replay-concurrency').value,playback:$('playback').checked,log:[],outputs:[]})}
 render();uploadNext();
}
function uploadFile(j){
 return new Promise((resolve,reject)=>{
 const x=new XMLHttpRequest();x.open('POST','/api/upload');x.setRequestHeader('X-Repair-Token',token);x.setRequestHeader('X-Modified',String(j.file.lastModified));x.setRequestHeader('X-Filename',encodeURIComponent(j.name));x.setRequestHeader('X-Fallback',j.fallback?'yes':'no');x.setRequestHeader('X-GPU',j.gpu);x.setRequestHeader('X-Workers',j.workers);x.setRequestHeader('X-Score-Batch',j.score_batch);x.setRequestHeader('X-Replay-Concurrency',j.replay_concurrency);x.setRequestHeader('X-Mode',j.mode);x.setRequestHeader('X-Playback',j.playback?'yes':'no');x.setRequestHeader('X-Min-Recovery',$('min-recovery').value||'95');x.setRequestHeader('Content-Type','application/octet-stream');
 x.upload.onprogress=e=>{if(e.lengthComputable){j.progress=100*e.loaded/e.total;j.message='Uploading '+fmt(e.loaded)+' of '+fmt(e.total);render()}};
 x.onload=()=>{try{const r=JSON.parse(x.responseText);if(x.status===201)resolve(r.job);else reject(Error(r.error||'Upload failed'))}catch(e){reject(e)}};
 x.onerror=()=>reject(Error('Cannot reach local server.'));x.send(j.file);
 });
}
async function uploadNext(){
 if(uploading)return;uploading=true;
 try{for(;;){const j=local.find(j=>j.status==='uploading'&&!j.started);if(!j)break;j.started=true;j.message='Uploading locally';render();
 try{const result=await uploadFile(j);local=local.filter(x=>x!==j);if(!history.some(x=>x.id===result.id))history.push(result)}catch(e){j.status='failed';j.message=e.message;j.stage='Upload failed';alertMsg(e.message)}render()}}
 finally{uploading=false;render()}
}
let initializedSettings=false;
async function poll(){
 if(clearing)return;
 const version=pollVersion;
 try{const r=await fetch('/api/jobs',{cache:'no-store'});if(!r.ok)throw Error('Server unavailable');const d=await r.json();if(version!==pollVersion)return;if(d.session!==document.body.dataset.session && !local.length){location.reload();return}history=d.jobs;
 $('workers').options[0].text='Default · '+d.workers;
 $('device').textContent=d.hardware.name;
 $('gpu').querySelector('[value=distributed-accurate]').disabled=!d.hardware.accuracy;
 $('gpu').querySelector('[value=distributed]').disabled=!('intel' in d.hardware);
 if(!initializedSettings){
   initializedSettings=true;
   nativePicker=!!d.hardware.native;
   $('native-bar').hidden=!nativePicker;
   if(nativePicker){
     $('browse').lastChild.textContent=' Browse with original dates';
     $('date-help').textContent='Browse to keep both dates. Drag and drop keeps only the modified date.';
   }
   const pref=d.settings;
   $('gpu').value=pref.gpu;
   $('workers').value=pref.workers;
   $('score-batch').value=pref.score_batch??4;
   $('replay-concurrency').value=pref.replay_concurrency??2;
   $('playback').checked=pref.playback;
   $('fallback').checked=pref.fallback;
   $('min-recovery').value=pref.min_recovery??95;
   document.querySelector('[data-mode="'+pref.mode+'"]').click();
 }
 scanErrors=d.scan_errors;
 scanning=d.scanning;
 const summary=d.summary;
 const timing=d.timing||{};
 const banner=$('batch');
 const key=JSON.stringify([summary,scanning,timing.done,timing.total,timing.eta]);
 if(banner.dataset.key!==key){
   banner.dataset.key=key;
   banner.replaceChildren();
   const status=document.createElement('span');
   status.textContent=scanning?'Scanning input…':
     (timing.total?`Queue ETA ${timing.eta} · ${timing.done}/${timing.total} finished`:'Queue is empty');
   banner.append(status);
   if(summary.message && !scanning){
     const note=document.createElement('span');note.textContent=' · '+summary.message;banner.append(note);
   }
   if(summary.folder)for(const ext of ['html','xlsx',...(summary.pdf?['pdf']:[])]){
     const a=document.createElement('a');
     a.className='small-btn';a.target='_blank';a.rel='noopener';
     a.href='/reports/'+summary.folder+'/Recovery.'+ext;
     a.textContent=ext==='xlsx'?'Excel':ext.toUpperCase();
     banner.append(a);
   }
 }
 for(const key of ['intel','qsv','cuda','nvenc']){
   const ok=d.hardware[key],el=$(key);
   el.dataset.ready=String(ok);
   el.textContent=(key==='intel'?'Intel OpenCL':key==='qsv'?'Intel Quick Sync':key.toUpperCase())+' · '+(ok===null?'testing':ok?'ready':'unavailable');
 }
 maxBytes=d.max_bytes;$('max-size').textContent=fmt(maxBytes);render()}
 catch(e){alertMsg('Local server disconnected. Restart the launcher if needed.')}
}
let filter='all',scanErrors=[],scanning=false;
const filters={all:'All',queued:'Queued',running:'Processing',verified:'Passed',failed:'Failed',review:'Needs review',paused:'Paused',cancelled:'Cancelled'};
for(const k in filters){
 const b=document.createElement('button');
 b.className='small-btn';b.dataset.filter=k;
 b.onclick=()=>{filter=k;render()};
 $('filters').append(b);
}
$('apply').onclick=async()=>{
 try{await localCommand('settings');$('saved').textContent=' Saved';await poll()}
 catch(e){alertMsg(e.message)}
};
document.querySelector('aside').addEventListener('change',()=>$('saved').textContent='');
const rowMap=new Map();
function render(){
 const all=[...history,...local];clearButton.disabled=clearing||picking||uploading||!all.length;$('queue-count').textContent=all.length+' '+(all.length===1?'file':'files');
 const counts={all:all.length+scanErrors.length,failed:scanErrors.length};
 $('queue-count').textContent=counts.all+(counts.all===1?' file':' files');
 for(const j of all){
   const k=j.status==='uploading'?'queued':j.status;
   counts[k]=(counts[k]||0)+1;
 }
 for(const b of $('filters').children){
   const k=b.dataset.filter;
   b.textContent=filters[k]+'  '+(counts[k]||0);
   b.setAttribute('aria-pressed',String(k===filter));
 }
 clearButton.disabled ||= scanning;
 $('scan-errors').textContent=['all','failed'].includes(filter)?scanErrors.map(e=>e.name+' · Import failed · '+e.message).join('\n'):'';
 $('no-match').hidden=!counts.all||!!counts[filter];
 const ready=all.some(j=>['verified','review'].includes(j.status)&&j.outputs?.length);
 $('download-all').classList.toggle('disabled',!ready);$('download-all').setAttribute('aria-disabled',String(!ready));empty.hidden=!!counts.all;
 for(const [id,row] of rowMap){if(!all.some(j=>j.id===id)){row.remove();rowMap.delete(id)}}
 for(const j of all){
 let row=rowMap.get(j.id);if(!row){row=$('job-template').content.firstElementChild.cloneNode(true);jobs.append(row);rowMap.set(j.id,row)}
 row.dataset.status=j.status;
 row.hidden=filter!=='all' && filter!==(j.status==='uploading'?'queued':j.status);
 const set=(sel,value)=>{const n=row.querySelector(sel);if(n.textContent!==String(value))n.textContent=value};
 set('.job-name',j.name);const badge=row.querySelector('.badge');badge.className='badge '+j.status;badge.textContent=labels[j.status]||j.status;
 set('.meta',fmt(j.bytes)+' · '+(j.mode==='deep'?'Deep repair':'Balanced')+(j.gpu==='hybrid'?' · Hybrid':j.gpu==='distributed-accurate'?' · Dual GPU accuracy':j.gpu==='distributed'?' · Dual GPU fast':'')+(j.workers?' · '+j.workers+' threads':'')+(j.gpu?.startsWith('distributed')?' · batch '+j.score_batch+' · '+j.replay_concurrency+' replays':'')+(j.report?.intel_planes && j.report?.cuda_planes?' · Intel + CUDA':j.report?.intel_planes?' · Intel OpenCL':j.report?.cuda_planes?' · CUDA scoring':j.gpu==='cpu'?' · CPU only':'')+(j.report?.encoder?' · '+encoders[j.report.encoder]:j.status==='running'&&j.encoder?' · '+encoders[j.encoder]:j.playback?' · H.264 copy':''));
 row.querySelector('.fill').style.width=Math.min(100,Math.max(0,j.progress||0))+'%';set('.percentage',Math.round(j.progress||0)+'%');
 set('.job-message',(j.attempts?.length?j.attempts.join(' → ')+' · ':'')+j.stage+' · '+(j.message||''));
 const signature=JSON.stringify(j.outputs||[]);const dl=row.querySelector('.downloads');
 if(dl.dataset.signature!==signature){dl.dataset.signature=signature;dl.replaceChildren();for(const f of j.outputs||[]){const a=document.createElement('a');a.className='download';a.href=f.url;a.download=f.name;a.textContent=f.kind==='recovered.mp4'?'Recovered MP4':f.kind==='playback.mp4'?'H.264 copy':'Report JSON';dl.append(a)}}
 const detail=row.querySelector('.detail-content');const report=j.report;
 const recovery=row.querySelector('.recovery');
 recovery.hidden=!report;
 if(report){
 const parts=[report.recovery_percent==null?'Frame recovery unavailable':
      report.recovery_percent+'% frames decoded ('+report.decoded_frames+'/'+report.expected_frames+')'+(report.minimum_recovery_percent!=null?' · go-enough '+report.minimum_recovery_percent+'%':'')];
   if(report.unflagged_frame_percent!=null && !report.codec_method)parts.push(report.unflagged_frame_percent+'% unflagged');
   if(report.screening_incomplete)parts.push('Visual scan incomplete');
   if(report.screened_frames)parts.push(report.screened_frames+' frames screened');
   if(report.noise_corrections?.length)parts.push('Corrected frames '+report.noise_corrections.join(', '));
   if(report.additional_frames)parts.push('Index rebuilt · '+report.additional_frames+' extra frames');
   if(report.visual_flags?.length)parts.push('Review frames '+report.visual_flags.join(', '));
   set('.recovery',parts.join(' · '));
 }
 const files=row.querySelector('.saved-files');
 files.hidden=!report;
 if(report)set('.saved-files',j.export_error?'Export warning · '+j.export_error:
    j.exports?.length?'Created and modified dates preserved in Exports · '+j.exports.join(', '):
    j.native?'No verified automatic export':j.dates_saved?'Modified date saved on local repair copy':'');
 if(!report)detail.textContent='';if(report){const m=report.media||{};const vals=[report.unflagged_frame_percent!=null&&!report.codec_method?report.unflagged_frame_percent+"% of frames unflagged (estimate only)":"",report.search_backend==='distributed'?('Candidate planes scored · Intel '+report.intel_planes+' · NVIDIA '+report.cuda_planes):'',...Object.entries(report.scoring_errors||{}).map(([device,error])=>device+' fallback: '+error),report.cuda_error?"CUDA fallback: "+report.cuda_error:"",report.roundtrip===true?(report.index_rebuilt?'Media payload round-trip matched':'FTP round-trip matched'):report.result==='already_playable'?'Already playable':'Round-trip unverified',report.ffmpeg_decode_passed?'Full decode passed':'Decode warnings',m.frames?m.frames+' frames':'',m.width?m.width+' × '+m.height:'',report.candidates?report.candidates.toLocaleString()+' candidates':'',report.decoder_warnings?.length?report.decoder_warnings.length+' HEVC sample warnings':'',report.visual_flags?.length?report.visual_flags.length+' visual heuristic flags':''];
 const text=vals.filter(Boolean).join(' · ');if(detail.textContent!==text)detail.textContent=text}
 set('.log',(j.log||[]).slice(-45).join('\n'));
 const actions=row.querySelector('.job-actions');if(actions.dataset.status!==j.status){actions.dataset.status=j.status;actions.replaceChildren();
 const add=(label,act,danger=false)=>{const b=document.createElement('button');b.type='button';b.className='small-btn'+(danger?' danger':'');b.textContent=label;b.addEventListener('click',()=>jobAction(j,act));actions.append(b)};
 if(['queued','running'].includes(j.status)){add('Pause','pause');add('Cancel','cancel',true)}
 else if(j.status==='paused'){add('Continue','continue');add('Remove','remove',true)}
 else if(j.id.startsWith('local-')){if(j.status==='failed')add('Remove','remove',true)}else if(['failed','review','cancelled','verified'].includes(j.status)){if(j.status!=='verified')add('Retry deep','retry');add('Remove','remove',true)}
 }
 }
}
async function jobAction(j,act){
 if(act==='remove'&&!j.id.startsWith('local-')&&!confirm('Remove this job and its working files? Your original and the Exports folder will be kept.'))return;
 if(j.id.startsWith('local-')){local=local.filter(x=>x!==j);render();return}
 try{const r=await fetch('/api/jobs/'+j.id+'/'+act,{method:'POST',headers:{'X-Repair-Token':token}});const d=await r.json();if(!r.ok)throw Error(d.error);await poll()}catch(e){alertMsg(e.message)}
}
poll();setInterval(poll,1200);
