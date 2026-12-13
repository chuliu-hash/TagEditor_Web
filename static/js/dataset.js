const datasetName = new URLSearchParams(location.search).get('dataset') || '';
function datasetUrl(path) {
    if (!datasetName) return path;
    const url = new URL(path, location.href);
    url.searchParams.set('dataset', datasetName);
    return url.href;
}
function datasetFetch(path, options) {
    return fetch(datasetUrl(path), options);
}
async function datasetJson(path, body) {
    const response = await datasetFetch(path, body === undefined ? {} : {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body)
    });
    const data = await response.json().catch(() => { throw Error('请求失败（HTTP ' + response.status + '）'); });
    if (!response.ok || data.error) throw new Error(data.error || '请求失败');
    return data;
}

const datasetKey = key => 'tag-editor/' + datasetName + '/' + key;
function datasetDialog(title) {
    const dialog = document.createElement('dialog');
    dialog.className = 'bg-white rounded-xl p-5 shadow-xl text-sm m-auto';
    dialog.style.cssText = 'width:min(780px,92vw);max-height:84vh;overflow:auto';
    dialog.innerHTML = '<header class="sticky top-0 flex justify-between items-center bg-white py-2 border-b"><strong></strong><button class="px-2" aria-label="关闭">✕</button></header><section class="space-y-3 py-3">加载中…</section>';
    dialog.querySelector('strong').textContent = title;
    dialog.querySelector('button').onclick = () => dialog.close();
    dialog.onclose = () => dialog.remove();
    document.body.append(dialog); dialog.showModal();
    return dialog.querySelector('section');
}
function actionButton(label, fn) {
    const button = document.createElement('button');
    button.className = 'rounded border px-2 py-1 mx-1 my-1 text-blue-700 hover:bg-blue-50';
    button.textContent = label;
    button.onclick = async () => {
        button.disabled = true;
        try { await fn(); } catch (err) { alert(err.message); } finally { button.disabled = false; }
    };
    return button;
}
async function showHistory() {
    const body = datasetDialog('操作历史 · ' + (datasetName || '默认数据集'));
    try {
        if (typeof saveCaption === 'function') await saveCaption();
        const {items} = await datasetJson('/history');
        body.textContent = items.length ? '' : '暂无可撤销的操作';
        for (const item of items) {
            const row = document.createElement('div');
            row.className = 'flex justify-between items-center gap-2 border-b';
            row.textContent = new Date(item.time * 1000).toLocaleString() + '　' + item.label + ' · ' + item.count + ' 个文件';
            row.append(actionButton(item.undone ? '重做' : '撤销', async () => {
                await datasetJson('/history', {id:item.id, action:item.undone ? 'redo' : 'undo'});
                location.reload();
            })); body.append(row);
        }
    } catch (error) { body.textContent = error.message; }
}
async function showModels() {
    const body = datasetDialog('模型与显存');
    const refresh = async name => {
        const info = await datasetJson('/models',name ? {name} : undefined);
        body.textContent = info.memory ? '可用 / 总显存　'+info.memory.join(' / ')+' MiB' : '尚无可用的 CUDA 显存统计';
        for (const [key,loaded] of Object.entries(info.models)) {
            const row = document.createElement('div'); row.textContent=key+(loaded?' · 已加载':' · 未加载');
            if (loaded) row.append(actionButton('释放',()=>refresh(key)));
            body.append(row);
        }
    };
    try { await refresh(); } catch (err) { body.textContent = err.message; }
}

document.addEventListener('DOMContentLoaded',()=>{
    document.querySelectorAll('header a[href^="/"]').forEach(link=>link.href=datasetUrl(link.href));
});
