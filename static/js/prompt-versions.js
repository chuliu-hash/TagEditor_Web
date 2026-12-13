const ptField = key=>document.getElementById('pt-'+key);
const splitTerms = text=>text.split(/[,，\n]/).map(s=>s.trim()).filter(Boolean);
const termKey = s=>s.toLowerCase().replaceAll('_',' ').replace(/^\((.*):[\d.]+\)$/,'$1');
function constrainedTags(tags) {
    const locked = new Set(splitTerms(ptField('locked').value).map(termKey));
    const excluded = new Set(splitTerms(ptField('excluded').value).map(termKey));
    const fixed = splitTerms(ptField('fixed').value);
    const seen = new Set();
    return [...fixed,...tags].filter(tag=>{
        const key=termKey(tag);
        if (seen.has(key) || (excluded.has(key) && !locked.has(key))) return false;
        seen.add(key);return true;
    });
}
function promptRules(initial=false) {
    const locked = new Set(splitTerms(ptField('locked').value).map(termKey));
    for (const row of _ptDiff) {
        const lock = ['modify','remove'].includes(row.op) && locked.has(termKey(row.from || row.tag));
        if (lock && !row.locked) row.previous=row.checked;
        if (lock) row.checked=false;
        else if (row.locked) row.checked=row.previous;
        row.locked=lock;
    }
    if (!initial) { renderDiff(); regenFinal(); }
}
function saveRequestTemplate() {
    const label=prompt('模板名称')?.trim(); if (!label) return;
    const data=JSON.parse(localStorage.getItem(datasetKey('templates')) || '[]');
    const fields=['request-input','fixed','locked','excluded'].map(id=>ptField(id).value);
    localStorage.setItem(datasetKey('templates'),JSON.stringify([...data.filter(v=>v.label!==label),{label,fields}]));
    showNotification('已保存模板','success');
}
function requestTemplates() {
    const body=datasetDialog('优化要求模板');body.textContent='';
    const data=JSON.parse(localStorage.getItem(datasetKey('templates')) || '[]');
    if (!data.length) body.textContent='先填写优化要求，再点保存模板。';
    for (const item of data) body.append(actionButton(item.label,()=>{
        ['request-input','fixed','locked','excluded'].forEach((id,i)=>ptField(id).value=item.fields[i]);
        promptRules();body.closest('dialog').close();
    }));
}
async function promptVersions() {
    const sid=_sid, body=datasetDialog('版本对比 · 相对当前结果');
    try {
        const {data}=await datasetJson('/prompt_sessions/'+encodeURIComponent(sid));
        body.textContent=data.versions?.length?'':'下一次生成后可在这里恢复之前的结果。';
        for(const [index,version] of Object.entries(data.versions||[]).reverse()) {
            const box=document.createElement('div'); box.className='border-b py-2 whitespace-pre-wrap';
            const before=(version.result.diff||[]).map(d=>effectiveTag({...d,checked:true})).filter(Boolean);
            const now=splitTerms(renderTags());
            box.textContent=version.updated_at+'　'+version.request+'\n新增　'+now.filter(t=>!before.includes(t)).join(', ')+'\n移除　'+before.filter(t=>!now.includes(t)).join(', ')+'\n原描述　'+version.result.caption+'\n当前描述　'+ptField('caption').value+'\n';
            box.append(actionButton('恢复此版本',async()=>{
                if (_sid!==sid || !confirm('恢复该版本？当前已生成的结果将保留在历史中，未保存的手改会丢失。')) return;
                await datasetJson('/prompt_sessions/'+encodeURIComponent(sid)+'/restore',{index:Number(index)});
                body.closest('dialog').close(); if (_sid===sid) loadSession(sid);
            }));body.append(box);
        }
    } catch (err) {body.textContent=err.message;}
}
async function applyToImage() {
    const name=localStorage.getItem(datasetKey('image'));
    if (!name) return showNotification('请先在标签编辑器选择图片','warning');
    try {
        const data=await datasetJson('/get_caption/'+encodeURIComponent(name));
        const body=datasetDialog('应用到 '+(datasetName||'默认数据集')+' / '+name);
        body.innerHTML='<label>标签<textarea rows="4" class="block w-full border p-2"></textarea></label><label>自然语言描述<textarea rows="4" class="block w-full border p-2"></textarea></label>';
        const [tags,desc]=body.querySelectorAll('textarea');
        tags.value=renderTags(); desc.value=ptField('caption').value;
        if (_ptFinalDirty) {
            const [line,...rest]=ptField('final-prompt').value.split('\n');
            tags.value=line;desc.value=rest.join('\n');
        }
        const img=new Image(120,120);img.src=datasetUrl('/thumbnail/'+encodeURIComponent(name));body.prepend(img);
        body.append(actionButton('确认替换标注',async()=>{
            await datasetJson('/annotation/'+encodeURIComponent(name),{tags:splitTerms(tags.value),description:desc.value,reviewed:false,revision:data.revision});
            body.closest('dialog').close();showNotification('已更新 '+name,'success');
        }));
    } catch (err) {showNotification(err.message,'error');}
}
