const byId = id => document.getElementById(id);
const checkedImages = new Set();
let catalog = {}, revision = '', savedReview = false, saveTimer, pendingSave, catalogSeq = 0;
const scopeNames = () => {
    switch (byId('scope')?.value) {
        case 'selected': return [...checkedImages].filter(name => allImages.includes(name));
        case 'current': return currentImageName ? [currentImageName] : [];
        case 'filtered': return visibleImages.slice();
        default: return allImages.slice();
    }
};
function updateSelection() {
    byId('selected-count').textContent = '已选 ' + checkedImages.size;
    byId('scope').value = checkedImages.size ? 'selected' : 'all';
}
function checkVisible(clear) {
    if (clear) checkedImages.clear();
    else visibleImages.forEach(name => checkedImages.add(name));
    updateSelection(); rebuildFileList();
}
function statusText(name) {
    const item = catalog[name];
    if (!item) return '…';
    if (item.error) return '异常';
    return (item.reviewed ? '✓ ' : '') + item.count + ' 标签 · ' + (item.described ? '有描述' : '无描述');
}
function renderFiles() {
    const list = byId('file-list');
    if (!list) return;
    const rowHeight = 48;
    const first = Math.max(0, Math.min(visibleImages.length - 1, Math.floor(list.scrollTop / rowHeight) - 5));
    const end = Math.min(visibleImages.length, first + Math.ceil(list.clientHeight / rowHeight) + 12);
    const rows = document.createDocumentFragment();
    const space = height => { const div = document.createElement('div'); div.style.height = height + 'px'; rows.append(div); };
    space(first * rowHeight);
    visibleImages.slice(first, end).forEach((name, offset) => {
        const row = document.createElement('div');
        row.className = 'file-item flex items-center gap-2 px-2 cursor-pointer hover:bg-gray-50 ' + (name === currentImageName ? 'bg-blue-50 text-blue-700' : '');
        row.style.height = rowHeight + 'px'; row.dataset.index = first + offset; row.dataset.image = name;
        const box = document.createElement('input'); box.type = 'checkbox'; box.checked = checkedImages.has(name); box.ariaLabel = '选择 ' + name;
        box.onclick = event => { event.stopPropagation(); if (box.checked) checkedImages.add(name); else checkedImages.delete(name); updateSelection(); };
        const label = document.createElement('div'); label.className = 'flex-1 min-w-0 text-xs truncate'; label.textContent = name; label.title = name;
        const state = document.createElement('small'); state.className = 'block ' + (catalog[name]?.error ? 'text-red-600' : 'text-gray-500'); state.textContent = statusText(name);
        label.append(state);
        const remove = document.createElement('button'); remove.className = 'del-btn text-gray-400 hover:text-red-600'; remove.textContent = '×'; remove.title = '删除'; remove.dataset.name = name; remove.dataset.index = first + offset;
        const thumb = new Image(34,34); thumb.loading = 'lazy'; thumb.className = 'object-contain h-9 w-9'; thumb.alt = '';
        thumb.src = datasetUrl('/thumbnail/' + encodeURIComponent(name));
        row.append(box,thumb,label,remove); rows.append(row);
    });
    space((visibleImages.length - end) * rowHeight);
    if (!visibleImages.length) rows.append('没有匹配的图片');
    list.replaceChildren(rows);
}
async function refreshCatalog() {
    const seq = ++catalogSeq;
    const data = await datasetJson('/catalog');
    if (seq !== catalogSeq) return;
    catalog = data.items;
    renderFiles();
}
function matchStatus(item, status) {
    if (!status) return true;
    if (status === 'error') return !!item?.error;
    if (!item || item.error) return false;
    return ({tags: !item.count, description: !item.described, done: item.count && item.described,
             reviewed: item.reviewed, pending: !item.reviewed})[status];
}
function setSaveState(message) { if (byId('save-state')) byId('save-state').textContent = message; }
function scheduleSave() {
    if (!revision || !(isDirty() || isNlDirty())) return;
    clearTimeout(saveTimer); setSaveState('待保存');
    saveTimer = setTimeout(() => saveCaption().catch(() => {}), 850);
}
async function saveCaption() {
    clearTimeout(saveTimer);
    while (pendingSave) await pendingSave;
    if (!currentImageName || !(isDirty() || isNlDirty())) return;
    if (!revision) throw Error('当前标注未加载');
    const image = currentImageName, seq = loadSeq;
    const tags = currentTags.map(item => item.tag.trim()).filter(Boolean);
    const description = byId('nl-textarea').value.trim(), reviewed = byId('reviewed').checked;
    setSaveState('保存中…');
    pendingSave = datasetJson('/annotation/' + encodeURIComponent(image), {tags, description, reviewed, revision}).then(data => {
        if (seq !== loadSeq) return;
        revision = data.revision; savedTags = data.tags.join(', ');
        if (currentTags.map(t=>t.tag.trim()).filter(Boolean).join(', ') === tags.join(', ') && savedTags !== tags.join(', ')) {
            currentTags = data.tags.map(tag=>({tag,translation: ''})); renderTags(); refillTranslations(currentTags);
        }
        savedNlCaption = description; savedReview = reviewed;
        catalog[image] = {count:data.tags.length, described:!!description, tags:data.tags, reviewed};
        renderFiles(); setSaveState('已保存');
        if (isDirty() || isNlDirty()) scheduleSave();
    }).catch(error => { setSaveState('未保存'); showNotification(error.message, 'error'); throw error; })
      .finally(() => {pendingSave = null;});
    await pendingSave;
    if (seq === loadSeq && (isDirty() || isNlDirty())) return saveCaption();
}
function saveNlCaption() { return saveCaption(); }
function openNlModal() { byId('description-panel').open = true; byId('nl-textarea').focus(); }
async function setupLibrary() {
    const select = byId('datasets');
    if (allImages.length) {
        byId('nl-textarea').oninput = event => { _updateNlMeta(event.target.value); scheduleSave(); };
        byId('reviewed').onchange = scheduleSave;
    }
    datasetJson('/datasets').then(result=>{
        result.names.forEach(name => select.add(new Option(name,name)));
        select.value = datasetName;
    }).catch(error=>showNotification(error.message,'error'));
    select.onchange = async () => {
        const target = select.value; select.value = datasetName;
        await saveCaption(); location.assign('/tag_editor?dataset=' + encodeURIComponent(target));
    };
    byId('new-dataset').onclick = async () => {
        const name = prompt('输入新数据集名称')?.trim(); if (!name) return;
        try { await saveCaption(); await datasetJson('/datasets',{name}); location.assign('/tag_editor?dataset=' + encodeURIComponent(name)); }
        catch (error) { showNotification(error.message,'error'); }
    };
    if (!allImages.length) return;
    const list = byId('file-list');
    list.onscroll = renderFiles; new ResizeObserver(renderFiles).observe(list);
    const rows = byId('tag-rows-content');
    new MutationObserver(scheduleSave).observe(rows,{childList:true});

    let suggestSeq = 0;
    const suggest = debounce(async (input, seq) => {
        if (!input.value.trim()) return;
        try {
            const data = await datasetJson('/danbooru_search',{keyword:input.value.trim(),limit:12,light:true});
            if (seq !== suggestSeq) return;
            byId('tag-options').replaceChildren(...data.results.map(item => new Option([item.cn_name, ({0:'常规',1:'画师',3:'作品',4:'角色',5:'元标签'})[item.category] || '其他', item.post_count].join(' · '),item.name)));
        } catch { byId('tag-options').replaceChildren(); }
    },220);
    rows.addEventListener('input',event => {
        const item=currentTags[Number(event.target.closest('[data-row]').dataset.row)];
        if (item) delete item.score;
        event.target.closest('[data-row]').querySelector('small')?.remove();
        scheduleSave(); suggest(event.target, ++suggestSeq);
        const values = currentTags.map(item => item.tag.trim().toLowerCase());
        rows.querySelectorAll('input').forEach((input,index) => input.classList.toggle('bg-amber-100',!!values[index] && values.indexOf(values[index]) !== index));
    });
    rows.addEventListener('paste',event => {
        const text = event.clipboardData.getData('text');
        if (!/[,，\r\n]/.test(text)) return;
        event.preventDefault();
        const tags = text.split(/[,，\r\n]+/).map(tag=>tag.trim()).filter(Boolean);
        if (!tags.length) return;
        currentTags.splice(+event.target.closest('[data-row]').dataset.row,1,...tags.map(tag=>({tag,translation:''})));
        renderTags(); refillTranslations(currentTags);
    });
    let dragging;
    rows.ondragstart = event => { dragging = event.target.closest('[data-row]')?.dataset.row; };
    rows.ondragover = event => event.preventDefault();
    rows.ondrop = event => {
        const target = event.target.closest('[data-row]'); if (!target || dragging == null) return;
        event.preventDefault(); currentTags.splice(+target.dataset.row,0,currentTags.splice(+dragging,1)[0]); dragging = null; renderTags();
    };
    rows.ondragend = () => {dragging = null;};
    await refreshCatalog();
    const query = new URLSearchParams(location.search).get('tag');
    if (query) { byId('file-filter-input').value = query; exactTagFilter = true; await applyFilter(); }
}

async function showQuality() {
    const body = datasetDialog('数据集检查');
    try {
        await saveCaption();
        const data = await datasetJson('/quality');
        body.textContent = data.total + ' 张图片　标注完整 ' + data.complete + '　已审核 ' + data.reviewed;
        const group = (title, names, preview=false) => {
            const el = document.createElement('details');
            const summary = document.createElement('summary'); summary.className = 'cursor-pointer py-1 font-medium';
            summary.textContent = title + ' · ' + names.length; el.append(summary); body.append(el);
            el.ontoggle = () => {
                if (!el.open || el.children.length > 1) return;
                el.append(actionButton('勾选这组图片', () => {
                    checkedImages.clear(); names.forEach(n=>checkedImages.add(n)); updateSelection(); renderFiles(); body.closest('dialog').close();
                }));
                const action = {'重复标签':'dedup','标注损坏':'reset'}[title];
                if (action) el.append(actionButton(action==='dedup'?'去重并保留顺序':'备份并重置损坏标注', async () => {
                    if (!confirm('处理这组 ' + names.length + ' 张图片？可以从操作历史撤销。')) return;
                    await datasetJson('/repair',{action,images:names}); location.reload();
                }));
                el.append(document.createElement('br'));
                for (const name of names) {
                    const item = actionButton(name, () => { location.assign(datasetUrl('/tag_editor#' + encodeURIComponent(name))); location.reload(); });
                    if (preview) {
                        const photo = new Image(144,144); photo.loading = 'lazy'; photo.className = 'object-contain h-36';
                        photo.src = datasetUrl('/thumbnail/' + encodeURIComponent(name)); item.prepend(photo);
                    }
                    el.append(item);
                }
            };
        };
        for (const [key,names] of Object.entries(data.issues)) group(key,names);
        data.exact.forEach(names=>group('完全重复',names,true));
        data.similar.forEach(names=>group('视觉相似，请人工确认',names,true));
        if (data.orphans.length) body.append('无对应图片的标注　' + data.orphans.join('、'));
        for (const [key, values] of Object.entries({...data.distribution, 高频标签:Object.fromEntries(data.common), 低频标签:Object.fromEntries(data.rare)})) {
            const el = document.createElement('details'); const head = document.createElement('summary');
            head.className = 'cursor-pointer font-medium'; head.textContent = key;
            el.append(head, Object.entries(values).map(([label,n])=>label+' × '+n).join('　')); body.append(el);
        }
    } catch (error) { body.textContent = error.message; }
}

const tagKnowledge = new Map();
const lookupKey = text=>text.trim().toLowerCase().replaceAll(' ','_');
function noteTranslations(tags, data) {
    const known = new Set(data.known || []);
    tags.forEach((tag,i)=>tagKnowledge.set(lookupKey(tag),{translation:data.translations[i]||'',known:known.has(lookupKey(tag)),time:Date.now()}));
    while (tagKnowledge.size>4000) tagKnowledge.delete(tagKnowledge.keys().next().value);
}
async function lookupTranslations(tags) {
    const missing=[...new Set(tags.filter(tag=>Date.now()-(tagKnowledge.get(lookupKey(tag))?.time||0)>60000))];
    if (missing.length) noteTranslations(missing,await datasetJson('/lookup_cache',{tags:missing}));
    return {translations:tags.map(tag=>tagKnowledge.get(lookupKey(tag))?.translation||'')};
}
function markUnknown() {
    document.querySelectorAll('#tag-rows-content input').forEach(input=>{
        const info=tagKnowledge.get(lookupKey(input.value));
        input.classList.toggle('text-orange-700',!!info && !info.known);
        input.title=info && !info.known?'标签库未收录':'';
    });
}
async function importFiles(form) {
    try {
        await saveCaption();
        const response=await datasetFetch('/upload',{method:'POST',body:new FormData(form)});
        if (!response.ok) throw Error((await response.json().catch(()=>({}))).error || '上传失败（HTTP '+response.status+'）');
        location.assign(response.url);
    } catch (error) {showNotification(error.message,'error');}
    finally { form.reset(); }
}
